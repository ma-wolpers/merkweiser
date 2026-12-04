"""Wartende Todo-Änderungen aus der Oberfläche, gebündelt geschrieben (W11, PLAN-SPAETERE-SCHRITTE.md).

Abhaken, verpasst und Ampel ändern die Zeile in der Oberfläche sofort; die
Änderung wartet hier, bis die Oberfläche ``flush`` ruft (Pause nach dem
letzten Klick, Navigation, andere Aktion, App im Hintergrund).

Invarianten:

* Schlüssel ist die **ursprüngliche** Adresse (``Target`` vom Zeichenzeitpunkt).
  Bis zum Flush ist die Datei unverändert, die Adresse also gültig.
* Je Todo zählt nur der **letzte Zielzustand** (Zielzustand statt Umschalten,
  wie ``edits.set_status``). Ist er wieder der ursprüngliche (abhaken und
  wieder lösen), fällt der Eintrag weg; geschrieben wird dann nichts.
* ``flush`` leert die Warteschlange **vor** dem Schreiben; ein Aufruf während
  des Schreibens (es gibt keinen, alles läuft auf dem Event-Loop) fände sie leer.
* Je Datei genau ein ``NotesService.set_todos``. Fehler einer Datei werden
  gemeldet, die anderen Dateien trotzdem geschrieben.

UI-neutral: kein Flet, kein Timer. Die Pause steuert die Oberfläche
(``Settings.flush_seconds``).

GRENZE(flush): Wird die App innerhalb der Pause hart beendet, ohne dass
Android einen Wechsel in den Hintergrund meldet, gehen die wartenden Klicks
verloren (die Datei bleibt im alten, gültigen Zustand).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ..core.edits import TodoChange, todo_text
from ..core.inline import TodoStatus, Urgency, parse_list_item
from ..core.patch import Target

if TYPE_CHECKING:
    from .notes_service import NotesService

CONFLICT_MESSAGE = ("Die Datei wurde zwischendurch verändert. Deine Fassung liegt als Konfliktdatei vor "
                    "(Einstellungen → Konflikte).")
"""Meldung, wenn ein Schreibvorgang als ``CONFLICTED`` endet (einzige Stelle; auch ``MobileApp.act``)."""


@dataclass(frozen=True)
class TodoState:
    """Status und Ampel eines Todos (angezeigt bzw. gewünscht).

    Attributes:
        status: ``OPEN``, ``DONE`` oder ``MISSED``.
        urgency: Ampel-Stufe.
    """

    status: TodoStatus
    urgency: Urgency


@dataclass
class FlushReport:
    """Ergebnis eines Flushs.

    Attributes:
        written: Zahl der Dateien mit einem Schreibvorgang.
        conflicted: Mindestens ein Schreibvorgang endete als Konfliktdatei.
        skipped: Nicht übernommene Änderungen mit Grund.
        errors: Fehlermeldungen je Datei.
    """

    written: int = 0
    conflicted: bool = False
    skipped: list[tuple[TodoChange, str]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def problems(self) -> list[str]:
        """Meldungen für die Oberfläche (leer = alles übernommen).

        Returns:
            Konflikthinweis, übersprungene Änderungen (Anzahl und erster Grund) und Fehler.
        """
        found = [CONFLICT_MESSAGE] if self.conflicted else []
        if self.skipped:
            found.append(f"{len(self.skipped)} Änderung(en) nicht übernommen: {self.skipped[0][1]}")
        return found + self.errors


class PendingTodos:
    """Warteschlange der Todo-Zielzustände bis zum nächsten Flush."""

    def __init__(self) -> None:
        self._entries: dict[Target, tuple[TodoState, TodoState]] = {}  # Ziel → (ursprünglich, gewünscht)

    def __bool__(self) -> bool:
        """``True``, solange etwas auf das Schreiben wartet."""
        return bool(self._entries)

    def put(self, target: Target, original: TodoState, wanted: TodoState) -> None:
        """Merkt sich den gewünschten Zustand eines Todos (der letzte gewinnt).

        Args:
            target: Ursprüngliche Adresse (vom Zeichenzeitpunkt).
            original: Zustand laut Datei beim Zeichnen. Bei einem schon
                wartenden Ziel bleibt der zuerst gemeldete.
            wanted: Gewünschter Zustand nach diesem Klick.
        """
        first = self._entries.get(target, (original, wanted))[0]
        if wanted == first:
            self._entries.pop(target, None)
        else:
            self._entries[target] = (first, wanted)

    def flush(self, service: "NotesService") -> FlushReport:
        """Schreibt alle wartenden Änderungen, je Datei ein ``set_todos``, und leert die Warteschlange.

        Args:
            service: Geöffneter Service.

        Returns:
            Bericht; ohne wartende Änderungen ein leerer.
        """
        entries, self._entries = self._entries, {}
        by_file: dict[str, list[TodoChange]] = {}
        for target, (first, wanted) in entries.items():
            by_file.setdefault(target.relpath, []).append(TodoChange(
                target, wanted.status if wanted.status is not first.status else None,
                wanted.urgency if wanted.urgency != first.urgency else None))
        report = FlushReport()
        for relpath, changes in by_file.items():
            try:
                written = service.set_todos(relpath, changes)
            except Exception as exc:  # eine Datei darf die anderen nicht aufhalten; sichtbar melden
                report.errors.append(f"{relpath}: {type(exc).__name__}: {exc}")
                continue
            report.written += 1
            report.conflicted |= written.result.state == "CONFLICTED"
            report.skipped.extend(written.skipped)
        if by_file:
            service.rescan()
        return report


def written_target(target: Target, state: TodoState) -> Target:
    """Adresse eines Todos, nachdem ``state`` geschrieben wurde (gleiche Zeile, neuer Text).

    Die Oberfläche braucht sie für Aktionen auf einer Zeile, deren Änderung
    gerade geflusht wurde (z. B. Verschieben). Der Text entsteht über
    ``edits.todo_text``, also genau so, wie ``set_todos`` ihn schreibt.

    Args:
        target: Ursprüngliche Adresse (vom Zeichenzeitpunkt).
        state: Geschriebener Zustand.

    Returns:
        Die neue Adresse; ist ``target`` kein Todo oder der Zustand für diesen
        Text nicht schreibbar (``set_todos`` hat ihn dann übersprungen), unverändert.
    """
    item = parse_list_item(target.expected_text)
    if item is None or not item.is_todo:
        return target
    try:
        text = todo_text(target.expected_text, item, state.status, state.urgency)
    except ValueError:
        return target
    return Target(target.relpath, target.line_no, text)
