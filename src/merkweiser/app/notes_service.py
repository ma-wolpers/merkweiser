"""NotesService: die einzige Fassade für Desktop und Mobile (PLAN.md, „App-Schicht“).

Bündelt Lesen (Tagesansicht, Todos, Suche, Konflikte) und alle Aktionen. Jede
Aktion folgt demselben Muster: Datei frisch lesen → Operation planen →
``step_ops.run_step`` (``Writer.write``, bei ``ChangedBeforeWriteError`` bis zu 3-mal neu planen),
danach ``StaleTargetError`` (die UI lädt neu und meldet es).

``start()`` führt die feste Startreihenfolge aus: Tausch-Wiederherstellung →
Resolve-Ops → Moves → Aufbewahrung → leere Tagesdateien entfernen → Scan →
Auto-Merge → Routinen (W9, ``routine_service.run_due``; auch bei jedem Poll
mit Änderungen oder neuem Tag).
"""

from __future__ import annotations

import functools
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Callable

from ..core import conflict_files as cf
from ..core.appdata import open_vault_data
from ..core.cleanup import empty_day_files, empty_deleted_versions
from ..core.automerge_log import AutoMergeEntry, automerge_log, hide_automerges, undone_manual_paths
from ..core.automerge_log import undo_automerge as _undo_automerge
from ..core.conflicts import CaseKind, ConflictCase, auto_merge, classify
from ..core.doc_cache import DocumentCache
from ..core.document import Document, ParsedNote, parse_document
from ..core.edits import TodoChange, TodoEdit, add_todo, set_project
from ..core.edits import set_todos as plan_todos
from ..core.fs_probe import GUARANTEE, VaultNotWritableError, probe_install_mode
from ..core.fsops import FsOps
from ..core.history import History
from ..core.backups import recover_undos
from ..core.duplicates import recover_duplicates
from ..core.time_ops import recover_time_ops
from ..core.move_exec import MoveResult, move_note, move_todo, recover_moves
from ..core.move_plan import MoveContext, move_context, tag_for_move
from ..core.tags import tag_from_input
from ..core.note_ops import NoteNotFoundError, append_note, delete_note, replace_note_text
from ..core.ops import OpStore
from ..core.patch import StaleTargetError, Target, resolve_line
from ..core.query import Filter, Hit, search
from ..core.recovery import RecoveryReport, recover
from ..core.resolve import ResolveOutcome, discard, manual_only_paths, recover_resolves, resolve
from ..core.retention import prune_ops, prune_sidecars
from ..core.safe_write import ChangedBeforeWriteError, WriteResult, Writer
from ..core.step_ops import run_step
from ..core.vault import DayPattern, VaultIndex, scan, write_target
from ..core.watch import Changes, State, observe, poll, stat_entry
from ..ports.clock import Clock
from .routine_service import RoutineReport, on_poll, run_due
from .settings import Settings
from .time_state import load_state
from .views import NoteRef

READ_ONLY_GUARANTEE = "keine (schreibgeschützt)"
#: Entscheidungstext beim automatischen Verwerfen leerer Versionen (Backups, Op-Manifest).
EMPTY_VERSION_DECISION = "Leere Konfliktversion automatisch verworfen (Hauptdatei fehlte)"


class ReadOnlyVaultError(PermissionError):
    """Aktion abgelehnt: Der Notizordner ist schreibgeschützt geöffnet."""


class SameDayMoveError(ValueError):
    """Verschieben abgelehnt: Das Zieldatum ist das Datum der Quelldatei (nichts geändert)."""


class ProjectConflictError(ValueError):
    """Verschieben abgelehnt: Ein neuer Projekttag würde ein bestehendes Projekt überschreiben (nichts geändert)."""


@dataclass(frozen=True)
class MoveTag:
    """Tag, den das Verschieben vorher an Todo und Überpunkt schreibt (Tag-Dialog).

    Attributes:
        name: Eingabe aus dem Dialog (mit oder ohne ``#``; bei Projekten mit oder ohne Präfix).
        project: ``True`` für einen Projekttag.
    """

    name: str
    project: bool = False


def _writes(method):
    """Markiert eine schreibende Service-Methode; im Schreibschutz wird sie abgelehnt.

    Args:
        method: Methode von ``NotesService``.

    Returns:
        Die umhüllte Methode, die bei ``read_only`` ``ReadOnlyVaultError`` wirft,
        bevor irgendetwas geplant oder geschrieben wird.
    """
    @functools.wraps(method)
    def guarded(self, *args, **kwargs):
        self.check_writable()
        return method(self, *args, **kwargs)
    return guarded


@dataclass
class StartReport:
    """Was beim Start passiert ist (für Hinweise in der Oberfläche)."""

    recovery: RecoveryReport
    resolves: list[ResolveOutcome] = field(default_factory=list)
    moves: list[MoveResult] = field(default_factory=list)
    undos: list[str] = field(default_factory=list)
    duplicates: list[str] = field(default_factory=list)
    time_ops: list[str] = field(default_factory=list)
    automerges: list[str] = field(default_factory=list)
    removed_empty: list[str] = field(default_factory=list)
    discarded_empty: list[str] = field(default_factory=list)
    routines: RoutineReport = field(default_factory=RoutineReport)


@dataclass(frozen=True)
class TodoWrite:
    """Ergebnis von ``NotesService.set_todos`` (W11).

    Attributes:
        result: Ergebnis des einen Schreibvorgangs.
        skipped: Nicht übernommene Änderungen mit Grund (``edits.TodoEdit.skipped``).
    """

    result: WriteResult
    skipped: tuple[tuple[TodoChange, str], ...] = ()


@dataclass(frozen=True)
class DayFile:
    """Eine Tagesdatei in der Tagesansicht."""

    relpath: str
    document: Document
    duplicate: bool
    has_conflict: bool


@dataclass(frozen=True)
class NoteMatch:
    """Eine ganze Notiz mit mindestens einem Suchtreffer (Suche zeigt ganze Notizen).

    Attributes:
        relpath: Tagesdatei.
        day: Datum der Tagesdatei.
        document: Gelesenes Dokument (zum Bauen der Notizkarte).
        note: Die Notiz in ``document``.
    """

    relpath: str
    day: date
    document: Document
    note: ParsedNote


class NotesService:
    """Fassade über einem Vault.

    Args:
        root: Vault-Ordner.
        app_data: App-Datenverzeichnis des Geräts.
        settings: Einstellungen.
        clock: Zeitquelle.
        fs: Dateisystem-Primitive (Tests: mit Fault-Injection). ``None``: die
            Install-Variante per Selbsttest im Vault ermitteln (``probe_install_mode``).

    Attributes:
        read_only: ``True``, wenn der Selbsttest keine Variante findet, mit der
            sich im Vault ohne Überschreiben schreiben lässt (PLAN.md, „No-Go“):
            Der Vault ist dann nur lesbar, der Start überspringt alle
            schreibenden Schritte, und schreibende Methoden werfen
            ``ReadOnlyVaultError``.
    """

    def __init__(self, root: Path, app_data: Path, settings: Settings, clock: Clock, fs: FsOps | None = None) -> None:
        self.root, self.settings, self.clock = root, settings.validated(), clock
        self.pattern = DayPattern(settings.pattern)
        self.read_only = False
        if fs is None:
            try:
                fs = FsOps(probe_install_mode(root))
            except VaultNotWritableError:
                self.read_only, fs = True, FsOps("excl")  # wird nie zum Schreiben benutzt (_writes)
        self.fs = fs
        self.data = open_vault_data(app_data, root)
        self.store = OpStore(self.data, clock, self.fs)
        self.history = History(self.data, clock)
        self.writer = Writer(root, self.data, self.store, self.fs, clock, self.history)
        self.cache = DocumentCache(root, settings.project_prefix)
        self.index: VaultIndex = scan(root, self.pattern)
        self.busy: set[str] = set()
        self._watch: State = {}
        self._own: State = {}  # eigene Schreibvorgänge seit dem letzten Poll (W11, ``_edit``)
        self.routines = RoutineReport()  # letzter Routinen-Durchlauf (W9)

    # --- Start und Beobachtung ----------------------------------------------------

    def start(self) -> StartReport:
        """Feste Startreihenfolge; danach sind alle Ops in einem definierten Zustand.

        Im Schreibschutz nur Scan und Beobachtung: Unvollständige Ops bleiben
        unangetastet, bis der Ordner wieder beschreibbar ist.

        Returns:
            Startbericht für Hinweise in der Oberfläche.
        """
        if self.read_only:
            self.rescan()
            self._watch = observe(self.root)
            return StartReport(RecoveryReport())
        report = StartReport(recover(self.writer))
        self.busy = report.recovery.busy_paths
        report.resolves = recover_resolves(self.writer, self.store)
        report.moves = recover_moves(self.writer, self.store, self.settings.project_prefix)
        report.undos = recover_undos(self.writer, self.store, self.settings.project_prefix)
        report.duplicates = recover_duplicates(self.writer, self.store, self.settings.project_prefix)
        report.time_ops = recover_time_ops(self.writer, self.store, self.settings.project_prefix)
        prune_sidecars(self.root, self.data)
        prune_ops(self.root, self.data, self.store, self.clock, self.settings.retention_days)
        self.rescan()
        report.removed_empty = self._remove_empty_day_files()
        report.discarded_empty = self._discard_empty_versions()
        report.automerges = self.auto_merge_all()
        report.routines = self.routines = run_due(self)  # W9: nach Merges, damit Tagesdateien bereinigt sind
        self._watch = observe(self.root)
        return report

    def check_writable(self) -> None:
        """Wirft ``ReadOnlyVaultError``, wenn der Vault schreibgeschützt geöffnet ist.

        Für schreibende Aktionen außerhalb dieser Klasse (z. B. ``app.interrupted``),
        damit sie dieselbe Sperre nutzen wie die mit ``_writes`` markierten Methoden.
        """
        if self.read_only:
            raise ReadOnlyVaultError("Der Notizordner ist schreibgeschützt geöffnet; Änderungen sind nicht möglich.")

    @property
    def write_guarantee(self) -> str:
        """Schreibgarantie für die Anzeige („voll“, „eingeschränkt (A1–A3)“ oder „keine (schreibgeschützt)“)."""
        return READ_ONLY_GUARANTEE if self.read_only else GUARANTEE[self.fs.install_mode]

    def rescan(self) -> VaultIndex:
        """Liest die Dateiliste neu."""
        self.index = scan(self.root, self.pattern)
        return self.index

    def poll(self) -> Changes:
        """Prüft auf Änderungen, schließt fällige Quarantänen ab und trägt Routinen ein (nicht im Schreibschutz).

        Der Routinen-Durchlauf (``routine_service.on_poll``) läuft bei Änderungen
        oder wenn seit dem letzten Durchlauf ein neuer Tag begonnen hat; sein
        Bericht steht danach in ``self.routines``.

        W11: Eigene Schreibvorgänge über ``_edit`` sind quittiert. Sieht der Poll
        eine Datei genau so, wie sie nach dem eigenen Schreiben war, meldet er
        sie **nicht** als Änderung (die Oberfläche zeigt den Stand schon). Eine
        fremde Änderung danach hat einen anderen Stat und wird gemeldet. Der
        Routinen-Durchlauf und der Rescan sehen weiterhin alle Änderungen.

        Returns:
            Die fremden Änderungen (ohne quittierte eigene).
        """
        if not self.read_only:
            self.writer.finish_due()
        changes, self._watch = poll(self.root, self._watch)
        own, self._own = self._own, {}
        if changes.any:
            self.rescan()
        self.routines = on_poll(self, changes) or self.routines  # W9: neuer Tag oder geänderte Dateien
        return Changes(added=frozenset(p for p in changes.added if own.get(p) != self._watch.get(p)),
                       removed=changes.removed,
                       modified=frozenset(p for p in changes.modified if own.get(p) != self._watch.get(p)))

    # --- Ansichten ------------------------------------------------------------------

    def day(self, day: date) -> list[DayFile]:
        """Alle Tagesdateien eines Datums (Dubletten markiert)."""
        paths = self.index.day_files.get(day, ())
        open_conflicts = {c.main_relpath for c in self.index.conflicts}
        return [DayFile(p, self.cache.get(p), len(paths) > 1, p in open_conflicts) for p in paths]

    def day_of(self, relpath: str) -> date | None:
        """Datum einer Tagesdatei laut Index.

        Args:
            relpath: Datei relativ zum Vault.

        Returns:
            Das Datum oder ``None``, wenn die Datei keine bekannte Tagesdatei ist.
        """
        return next((d for d, paths in self.index.day_files.items() if relpath in paths), None)

    def search(self, criteria: Filter) -> list[Hit]:
        """Suche über alle Tagesdateien (Semantik im Core, für alle UIs gleich)."""
        docs = [(p, d, self.cache.get(p)) for d, paths in self.index.day_files.items() for p in paths]
        return search(docs, criteria)

    def search_notes(self, criteria: Filter) -> list[NoteMatch]:
        """Suche, gruppiert zu ganzen Notizen (je Datei und Notiz einmal, Reihenfolge wie ``search``).

        Args:
            criteria: Suchkriterien.

        Returns:
            Eine ``NoteMatch`` je Notiz mit mindestens einem Treffer.

        Raises:
            InvalidQuery: bei ungültigem regulärem Ausdruck.
        """
        matches, seen = [], set()
        for hit in self.search(criteria):
            if (hit.relpath, hit.note_index) in seen:
                continue
            seen.add((hit.relpath, hit.note_index))
            document = self.cache.get(hit.relpath)
            matches.append(NoteMatch(hit.relpath, hit.day, document, document.notes[hit.note_index]))
        return matches

    def conflicts(self) -> list[ConflictCase]:
        """Aktuelle Konfliktfälle."""
        renames = load_state(self.data).rename_pairs()  # Tätigkeits-Umbenennungen dieses Geräts (S2)
        return classify(self.root, self.writer, self.index, self.busy, self._manual_paths(), renames)

    def _manual_paths(self) -> set[str]:
        """Konfliktdateien, die nie automatisch behandelt werden (Resolve-Ops und rückgängig gemachte Auto-Merges)."""
        return manual_only_paths(self.store) | undone_manual_paths(self.store)

    @_writes
    def auto_merge_all(self) -> list[str]:
        """Führt alle automatisch zusammenführbaren Fälle aus (Kette je Hauptdatei)."""
        done = []
        for _round in range(len(self.index.conflicts) + 1):
            cases = [c for c in self.conflicts() if c.kind is CaseKind.AUTO]
            if not cases:
                break
            for case in cases:
                op_id = auto_merge(self.writer, self.store, case)
                if op_id:
                    done.append(op_id)
            self.rescan()
        return done

    def automerges(self, limit: int = 20) -> list[AutoMergeEntry]:
        """Liste „Automatisch zusammengeführt“, neueste zuerst.

        Args:
            limit: Höchstzahl der Einträge.

        Returns:
            Einträge mit Bytes vorher/nachher und Rückgängig-Zustand.
        """
        return automerge_log(self.store, limit)

    def hide_automerges(self, op_ids: list[str]) -> list[str]:
        """Blendet Einträge der Auto-Merge-Liste aus (nur Anzeige; Backup und Rückgängig-Wirkung bleiben).

        Schreibt nur in die App-Daten, nie in den Vault; daher auch im Schreibschutz erlaubt.

        Args:
            op_ids: Automerge-Ops.

        Returns:
            Tatsächlich ausgeblendete ``op-id``s.
        """
        return hide_automerges(self.store, op_ids)

    @_writes
    def undo_automerge(self, op_id: str) -> str:
        """Macht einen Auto-Merge rückgängig; die Konfliktdatei bleibt danach „nur manuell“.

        Args:
            op_id: Die Automerge-Op.

        Returns:
            Pfad der wiederhergestellten Konfliktdatei.
        """
        restored = _undo_automerge(self.writer, self.store, op_id)
        self.rescan()
        return restored

    @_writes
    def resolve(self, case: ConflictCase, result: bytes, decision: str,
                manual_only: tuple[str, ...] = ()) -> ResolveOutcome:
        """Wendet eine explizite Konfliktentscheidung an (Resolve-Op mit Marker)."""
        outcome = resolve(self.writer, self.store, case.conflict.main_relpath, case.main_bytes,
                          case.conflict.relpath, case.conflict_bytes, result, decision, manual_only)
        self.rescan()
        return outcome

    @_writes
    def discard(self, case: ConflictCase, decision: str = "Version verworfen") -> ResolveOutcome:
        """Verwirft eine Konfliktversion (ins Backup), ohne die Hauptdatei zu schreiben.

        Args:
            case: Der Fall (üblich: ``MAIN_DELETED``).
            decision: Lesbare Beschreibung für Op und Backups.

        Returns:
            Ergebnis der Verwerfen-Op (``INTERRUPTED``: nichts entfernt, neu anzeigen).
        """
        outcome = discard(self.writer, self.store, case.conflict.main_relpath, case.main_bytes,
                          case.conflict.relpath, case.conflict_bytes, decision)
        self.rescan()
        return outcome

    # --- Aktionen ---------------------------------------------------------------------

    @_writes
    def set_todos(self, relpath: str, changes: list[TodoChange]) -> TodoWrite:
        """Zielzustände (Status, Ampel) mehrerer Todos einer Datei in **einem** Schreibvorgang (W11).

        Einziger Schreibweg für Abhaken, verpasst und Ampel aus der Oberfläche
        (``app.pending_todos`` bündelt die Klicks). Ziele, die nicht mehr passen,
        werden übersprungen statt alles abzubrechen (``edits.set_todos``).

        Args:
            relpath: Tagesdatei.
            changes: Zielzustände; alle Ziele liegen in ``relpath``.

        Returns:
            Ergebnis des Schreibvorgangs und übersprungene Änderungen (aus der
            letzten Planung, falls ``run_step`` neu geplant hat).

        Raises:
            ValueError: Ein Ziel liegt in einer anderen Datei.
            StaleTargetError: Datei fehlt oder wurde wiederholt extern geändert.
        """
        if any(change.target.relpath != relpath for change in changes):
            raise ValueError(f"set_todos: alle Ziele müssen in {relpath} liegen")
        planned: list[TodoEdit] = []

        def build(doc: Document) -> bytes:
            planned.append(plan_todos(doc, changes))
            return planned[-1].data

        result = self._edit(relpath, build)
        return TodoWrite(result, planned[-1].skipped if planned else ())

    @_writes
    def set_project(self, target: Target, name: str | None) -> WriteResult:
        """Explizites Projekt eines Todos setzen bzw. entfernen."""
        prefix = self.settings.project_prefix
        return self._edit(target.relpath, lambda doc: set_project(doc, target, name, prefix))

    @_writes
    def add_todo(self, relpath: str, note_index: int, text: str, parent: Target | None = None) -> WriteResult:
        """Neues Todo in eine Notiz einfügen."""
        return self._edit(relpath, lambda doc: add_todo(doc, note_index, text, parent))

    @_writes
    def append_note(self, text: str, day: date | None = None) -> WriteResult:
        """Neue Notiz in der Tagesdatei eines Tages; die Datei entsteht erst hier (Create-only).

        Args:
            text: Notiztext.
            day: Tag der Notiz; ``None`` heißt heute (laut Clock).

        Returns:
            Ergebnis des Schreibvorgangs.
        """
        relpath = write_target(self.index, self.pattern, day or self.clock.today())
        result = self._edit(relpath, lambda doc: append_note(doc, text), allow_missing=True)
        self.rescan()
        return result

    @_writes
    def delete_note(self, relpath: str, original: tuple[str, ...]) -> WriteResult:
        """Notiz samt einem angrenzenden Trenner löschen."""
        return self._edit(relpath, lambda doc: delete_note(doc, original))

    @_writes
    def replace_note_text(self, relpath: str, planned_raw: bytes, original: tuple[str, ...],
                          text: str) -> WriteResult:
        """Rohtext einer Notiz ersetzen; ist sie nicht mehr eindeutig auffindbar → eigene Konfliktdatei.

        Args:
            relpath: Datei.
            planned_raw: Dateiinhalt beim Öffnen des Editors (Planungsstand, Basis).
            original: Inhaltszeilen der Notiz beim Öffnen.
            text: Neuer Notiztext.
        """
        try:
            return self._edit(relpath, lambda doc: replace_note_text(doc, original, text))
        except NoteNotFoundError:
            ours = replace_note_text(self._parse(planned_raw), original, text)
            rel, base_id = cf.create_own_conflict(self.writer, relpath, ours, planned_raw)
            self.rescan()
            return WriteResult(base_id or "", "CONFLICTED", [rel])

    def note_of(self, target: Target) -> tuple[Document, ParsedNote] | None:
        """Die Notiz, die das Todo an ``target`` enthält – frisch aufgelöst (Notiz-Unterseite, W7).

        Gleiche Zeile mit gleichem Text, sonst eindeutige Suche (``patch.resolve_line``);
        nie eine andere Notiz.

        Args:
            target: Adresse des Todos aus der Liste.

        Returns:
            ``(Dokument, Notiz)`` oder ``None``, wenn Datei fehlt, die Zeile nicht
            (mehr) eindeutig ist oder dort kein Listenpunkt beginnt.
        """
        try:
            doc = self.cache.get(target.relpath)
            return doc, doc.item_at(resolve_line(doc.source, target))[0]
        except (FileNotFoundError, StaleTargetError):
            return None

    def move_info(self, target: Target) -> MoveContext:
        """Kontext eines Todos vor dem Verschieben (alleiniges Todo, Überpunkt, Projekte), frisch gelesen.

        Args:
            target: Zeile des Todos.

        Returns:
            Der Kontext für den Tag-Dialog.

        Raises:
            StaleTargetError: Todo nicht eindeutig auffindbar.
        """
        return move_context(self._parse((self.root / target.relpath).read_bytes()), target)

    @_writes
    def move_todo(self, target: Target, day: date, tag: MoveTag | None = None) -> MoveResult:
        """Todo samt Teilbaum (bzw. die ganze Notiz, wenn es ihr alleiniges Todo ist) verschieben.

        Ablauf: (1) alle Prüfungen **vor** jedem Schreiben (gleiches Datum,
        Tag-Name, Projektkonflikt); (2) mit ``tag`` den Tag an Todo und
        Überpunkt schreiben (ein normaler, neu planbarer Edit); (3) das Todo im
        neuen Stand neu auflösen (nie ein veraltetes Target weiterverwenden);
        (4) Move-Protokoll. Ein Absturz zwischen (2) und (4) hinterlässt nur
        zusätzliche Tags; die Vorfassung liegt als Backup in der Write-Op.

        Args:
            target: Zeile des Todos.
            day: Zieldatum.
            tag: Optionaler Tag aus dem Tag-Dialog.

        Returns:
            Ergebnis des Move-Protokolls. Scheitert (3) oder (4) nach
            geschriebenem Tag, nennt der Hinweis das („Tag gesetzt, …“).

        Raises:
            SameDayMoveError: ``day`` ist das Datum der Quelldatei; nichts geändert.
            ValueError: ungültiger Tag-Name; nichts geändert.
            ProjectConflictError: Projekttag würde ein Projekt überschreiben; nichts geändert.
            StaleTargetError: Todo nicht eindeutig auffindbar (vor dem Tag-Schreiben).
        """
        dst = self._move_target(target.relpath, day, "Das Todo")
        prefix = self.settings.project_prefix
        if tag is not None:
            name = tag_from_input(tag.name, tag.project, prefix)
            if tag.project and (conflict := self.move_info(target).project_conflict(name.split("/", 1)[1])):
                raise ProjectConflictError(conflict)
            target = self._tag_for_move(target, name)
        try:
            result = move_todo(self.writer, self.store, target.relpath, target, dst, prefix)
        except StaleTargetError as exc:
            if tag is None:
                raise
            result = MoveResult("", "INCOMPLETE", f"Tag gesetzt, Verschieben fehlgeschlagen: {exc}")
        for path in (target.relpath, dst):
            self.cache.forget(path)
        self.rescan()
        if tag is not None and result.state != "DONE" and not result.hint.startswith("Tag gesetzt"):
            result = MoveResult(result.op_id, result.state, f"Tag gesetzt, Verschieben fehlgeschlagen: {result.hint}")
        return result

    @_writes
    def move_note(self, ref: NoteRef, day: date) -> MoveResult:
        """Ganze Notiz auf ``day`` verschieben (W7, nur von der Notiz-Unterseite).

        Gleiches Protokoll wie ``move_todo`` (``move_exec.move_note``): am Zieltag
        Zusammenführen mit genau einer gleichen Themennotiz, sonst neue Notiz.

        Args:
            ref: Adresse der Notiz beim Öffnen (``views.note_ref``).
            day: Zieldatum.

        Returns:
            Ergebnis des Move-Protokolls.

        Raises:
            SameDayMoveError: ``day`` ist das Datum der Quelldatei; nichts geändert.
            NoteNotFoundError: Notiz inzwischen verändert bzw. doppelt; nichts geändert.
        """
        dst = self._move_target(ref.relpath, day, "Die Notiz")
        try:
            return move_note(self.writer, self.store, ref.relpath, ref.original, dst, self.settings.project_prefix)
        except NoteNotFoundError as exc:
            raise NoteNotFoundError(f"Die Notiz hat sich inzwischen geändert oder steht doppelt in der Datei – "
                                    f"nichts verschoben ({exc}).") from exc
        finally:
            for path in (ref.relpath, dst):
                self.cache.forget(path)
            self.rescan()

    def _move_target(self, relpath: str, day: date, what: str) -> str:
        """Gemeinsame Vorbedingung für Todo und Notiz: anderes Datum, Zieldatei des Tages.

        Args:
            relpath: Quelldatei.
            day: Zieldatum.
            what: „Das Todo“ bzw. „Die Notiz“ für die Meldung.

        Returns:
            Zieldatei (``vault.write_target``).

        Raises:
            SameDayMoveError: ``day`` ist das Datum der Quelldatei.
        """
        if self.day_of(relpath) == day:
            raise SameDayMoveError(f"{what} steht schon am {day:%d.%m.%Y}.")
        return write_target(self.index, self.pattern, day)

    def _tag_for_move(self, target: Target, name: str) -> Target:
        """Schreibt den Tag vor dem Verschieben und liefert das neu aufgelöste Target des Todos.

        Args:
            target: Zeile des Todos (Stand vor dem Tag).
            name: Gültiger Tag-Name ohne ``#``.

        Returns:
            Target des Todos im neu geschriebenen Stand.
        """
        moved: list[Target] = []

        def build(doc: Document) -> bytes:
            raw, new_target = tag_for_move(doc, target, name)
            moved[:] = [new_target]
            return raw

        self._edit(target.relpath, build)
        return moved[-1]

    # --- intern -----------------------------------------------------------------------

    def _remove_empty_day_files(self) -> list[str]:
        """Entfernt leere Tagesdateien (nur Leerraum und ``---``) über das sichere Löschprotokoll.

        Ändert sich eine Datei zwischen Prüfung und Löschen, bleibt sie stehen.

        Returns:
            Entfernte Pfade (relativ zum Vault).
        """
        removed = []
        for relpath, raw in empty_day_files(self.root, self.index, self.busy):
            try:
                self.writer.remove(relpath, raw)
            except ChangedBeforeWriteError:
                continue
            removed.append(relpath)
        if removed:
            self.rescan()
        return removed

    def _discard_empty_versions(self) -> list[str]:
        """Verwirft leere Versionen fehlender Hauptdateien (W8, Nutzerentscheidung 2026-11-10).

        Über ``self.discard`` (Backup, Marker, Inhaltsprüfung); eine Version,
        die sich inzwischen geändert hat, bleibt als Fall stehen.

        Returns:
            Verworfene Konfliktdateien (relativ zum Vault).
        """
        return [case.conflict.relpath
                for case in empty_deleted_versions(self.conflicts(), self.busy, self._manual_paths())
                if self.discard(case, EMPTY_VERSION_DECISION).state == "DONE"]

    def _parse(self, raw: bytes) -> Document:
        """Liest Bytes mit dem eingestellten Projekt-Präfix ein."""
        return parse_document(raw, self.settings.project_prefix)

    def _edit(self, relpath: str, build: Callable[[Document], bytes], allow_missing: bool = False) -> WriteResult:
        """Lesen → planen → schreiben über die eine Schreibschleife ``step_ops.run_step``.

        ``run_step`` plant bei externer Änderung bis zu ``MAX_REPLANS``-mal neu.
        Diese Hülle ergänzt nur, was die Einzel-Edits der Oberfläche brauchen.

        Args:
            relpath: Datei relativ zum Vault.
            build: ``dokument → neue Bytes`` auf dem frisch gelesenen Stand.
            allow_missing: ``True`` → eine fehlende Datei wird angelegt
                (``append_note``); sonst ist sie ein veraltetes Ziel.

        Returns:
            Ergebnis des Schreibvorgangs; ``WriteResult("", "DONE")``, wenn
            ``build`` nichts geändert hat.

        Raises:
            StaleTargetError: Datei fehlt (ohne ``allow_missing``), Ziel veraltet
                oder wiederholt extern geändert.
        """
        def plan(doc: Document, before: bytes | None) -> bytes:
            if before is None and not allow_missing:
                raise StaleTargetError(f"{relpath} existiert nicht mehr")
            return build(doc)

        result = run_step(self.writer, None, relpath, self.settings.project_prefix, plan)
        self.cache.forget(relpath)
        entry = stat_entry(self.root / relpath)
        if result is not None and entry is not None:
            self._own[relpath] = entry  # W11: quittiert, ``poll`` meldet es nicht als fremde Änderung
        return result or WriteResult("", "DONE")
