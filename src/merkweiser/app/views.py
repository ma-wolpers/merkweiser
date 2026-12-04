"""UI-neutrale Anzeigemodelle für Desktop und Mobile (keine Flet-/Tk-Abhängigkeit).

Wandelt Dokumente und Suchtreffer in einfache, testbare Zeilen um (Konflikte:
``conflict_views``). Die Oberflächen rendern nur noch und reichen ``Target``-Adressen an den
``NotesService`` zurück.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Callable

from ..core.document import Document, ParsedNote
from ..core.inline import TodoStatus, Urgency, find_tags
from ..core.outline import Node, NodeKind
from ..core.patch import Target
from ..core.move_plan import MoveContext
from ..core.query import STATUS_OF_FILTER, Filter, Hit
from ..core.rhythm import WEEKDAYS
from ..core.routines import Occurrence
from ..core.tags import tag_from_input
from ..core.topics import is_empty_topic


@dataclass(frozen=True)
class Row:
    """Eine Anzeigezeile einer Notiz.

    Attributes:
        kind: ``topic``, ``item``, ``todo`` oder ``other``.
        text: Anzeigetext der ersten Zeile (Marker und Checkbox entfernt).
        depth: Einrückungstiefe im Baum (0 = oberste Ebene).
        status: Todo-Zustand (offen/erledigt/verpasst) bei Todos, sonst ``None``.
        urgency: Dringlichkeitsstufe (``Urgency``).
        tags: Effektive Tags (sortiert).
        target: Adresse der ersten Zeile (für Aktionen) oder ``None``.
        more: Weitere Zeilen des Knotens: beim Thema die Erläuterung, bei
            Punkten und Todos die Fortsetzungszeilen (ohne Einrückung, damit
            sie bündig unter dem Text stehen), bei „Sonstigem“ der Rest
            (Einrückung bleibt, z. B. in Codeblöcken).
        empty_topic: ``True`` für ein leeres Thema (``...`` bzw. nur Tags);
            ``text`` ist dann „kein Thema“ plus die Tags der Themenzeile.
    """

    kind: str
    text: str
    depth: int
    status: TodoStatus | None
    urgency: Urgency
    tags: tuple[str, ...]
    target: Target | None
    more: tuple[str, ...] = ()
    empty_topic: bool = False

    @property
    def done(self) -> bool | None:
        """Wert der Checkbox (``checkbox_value``)."""
        return checkbox_value(self.status)


def hit_heading(row: "HitRow") -> str:
    """Kopfzeile einer Trefferzeile: ``Datum · Kontext`` (einzige Formulierung; Todos-, Such- und Vorschauzeilen)."""
    return f"{row.day} · {row.context}" if row.context else row.day


def checkbox_value(status: TodoStatus | None) -> bool | None:
    """Checkbox-Wert eines Todo-Zustands: erledigt → ``True``, offen/verpasst → ``False``.

    Die Checkbox kennt nur erledigt/offen; „verpasst“ zeigt die Oberfläche
    zusätzlich über ⊘ und Durchstreichung (W9).

    Args:
        status: Zustand oder ``None`` (kein Todo).

    Returns:
        ``True``/``False`` bei Todos, ``None`` sonst.
    """
    return None if status is None else status is TodoStatus.DONE


STATE_SYMBOL: dict[TodoStatus, str] = {TodoStatus.OPEN: "☐", TodoStatus.DONE: "☑", TodoStatus.MISSED: "⊘"}
"""Einzige Quelle Symbol je Todo-Zustand (Konfliktdialog, Zusammenfassungen)."""

STATE_WORD: dict[TodoStatus, str] = {status: f.value for f, status in STATUS_OF_FILTER.items()}
"""Wort je Todo-Zustand (offen/erledigt/verpasst), abgeleitet aus den Status-Filter-Werten."""

STATE_CHOICES: tuple[TodoStatus, ...] = (TodoStatus.DONE, TodoStatus.MISSED, TodoStatus.OPEN)
"""Wählbare Todo-Zustände in Anzeigereihenfolge (Konfliktdialog W8/W9)."""


def tag_list(text: str) -> tuple[str, ...]:
    """Tags aus einer Eingabe (Leerzeichen getrennt, ``#`` optional); einzige Quelle für Tag-Eingabefelder.

    Genutzt vom Filter des Todos-Tabs und vom Routinen-Dialog (Tags der Überschrift).

    Args:
        text: Eingabe.

    Returns:
        Tag-Namen ohne ``#``; leere Teile entfallen.
    """
    return tuple(part.lstrip("#") for part in text.split() if part.strip("#"))


EMPTY_TOPIC_LABEL = "kein Thema"


def note_rows(relpath: str, doc: Document, note: ParsedNote) -> list[Row]:
    """Anzeigezeilen einer Notiz in Dateireihenfolge.

    Args:
        relpath: Datei relativ zum Vault.
        doc: Dokument.
        note: Notiz im Dokument.

    Returns:
        Zeilen; implizite Themen erscheinen nicht.
    """
    rows = []
    for node in note.outline.nodes:
        if node.implicit or not node.lines:
            continue
        line = doc.line_text(node.lines[0])
        item = node.item
        is_todo = bool(item and item.is_todo)
        empty = node.kind is NodeKind.TOPIC and is_empty_topic(line)
        rows.append(Row(kind="todo" if is_todo else node.kind.value,
                        text=empty_topic_text(line) if empty else display_text(line, node),
                        depth=_depth(note, node), status=item.status if is_todo else None,
                        urgency=item.urgency if item else Urgency.NONE, tags=tuple(sorted(note.tags[node.index].effective)),
                        target=Target(relpath, node.lines[0], line), more=_more_lines(doc, node),
                        empty_topic=empty))
    return rows


def empty_topic_text(line: str) -> str:
    """Anzeigetext eines leeren Themas: „kein Thema“ plus die Tags der Zeile.

    Args:
        line: Themenzeile (``...``, ``#schule``, ``... #a #b`` …).

    Returns:
        „kein Thema“ bzw. „kein Thema · #a #b“ (Originalschreibweise).
    """
    tags = " ".join(f"#{tag.name}" for tag in find_tags(line))
    return f"{EMPTY_TOPIC_LABEL} · {tags}" if tags else EMPTY_TOPIC_LABEL


def _more_lines(doc: Document, node: Node) -> tuple[str, ...]:
    """Weitere Zeilen eines Knotens für die Anzeige (siehe ``Row.more``).

    Args:
        doc: Dokument.
        node: Knoten mit mindestens einer Zeile.

    Returns:
        Zeilen ab der zweiten; bei Thema und Punkten ohne Rand-Leerraum.
    """
    rest = (doc.line_text(no) for no in node.lines[1:])
    if node.kind is NodeKind.OTHER:
        return tuple(line.rstrip() for line in rest)
    return tuple(line.strip() for line in rest)


def display_text(line: str, node: Node) -> str:
    """Anzeigetext ohne Listenmarker und Checkbox.

    Args:
        line: Erste Zeile des Knotens.
        node: Der Knoten.

    Returns:
        Getrimmter Anzeigetext.
    """
    if node.item is not None:
        return line[node.item.body_start:].strip()
    return line.strip()  # Überschriften sind gewöhnlicher Text: „# Woche“ bleibt sichtbar


def _depth(note: ParsedNote, node: Node) -> int:
    """Tiefe eines Knotens: Anzahl der sichtbaren Vorfahren."""
    depth, parent = 0, node.parent
    while parent is not None:
        if not note.outline.nodes[parent].implicit:
            depth += 1
        parent = note.outline.nodes[parent].parent
    return depth


@dataclass(frozen=True)
class HitRow:
    """Ein Suchtreffer für Listen (Todos, Suche).

    Attributes:
        day: Datum der Tagesdatei (ISO).
        text: Inhalt ohne Marker und Checkbox (Dringlichkeits-Markierung noch
            enthalten; die Anzeige nutzt ``inline.strip_urgency``).
        context: Kontextpfad (Thema › Eltern-Punkte).
        status: Todo-Zustand (offen/erledigt/verpasst) bei Todos, sonst ``None``.
        urgency: Dringlichkeitsstufe.
        target: Adresse der Zeile; ``None`` bei einer Vorschauzeile.
        preview: Kommende Routinen-Instanz (W9), die noch in keiner Tagesdatei
            steht, sonst ``None``. Die Oberfläche zeichnet solche Zeilen an
            genau einer Stelle anders (``routine_view.preview_line``).
        tree: Tab „Todos“ (W10): Zeilen des Todo-Baums ab diesem Todo
            (es selbst mit Tiefe 0, darunter seine Nachfahren), aus
            ``todo_list.todo_trees``; leer bei anderen Treffern.
    """

    day: str
    text: str
    context: str
    status: TodoStatus | None
    urgency: Urgency
    target: Target | None
    preview: Occurrence | None = None
    tree: tuple[Row, ...] = ()

    @property
    def done(self) -> bool | None:
        """Wert der Checkbox (``checkbox_value``)."""
        return checkbox_value(self.status)


def hit_rows(hits: list[Hit]) -> list[HitRow]:
    """Anzeigezeilen für Suchtreffer.

    Args:
        hits: Treffer aus ``NotesService.search``.

    Returns:
        Zeilen mit Datum, Anzeigetext und Kontextpfad.
    """
    rows = []
    for hit in hits:
        is_todo = hit.status.is_todo
        text = hit.text.strip()
        if is_todo:
            text = text.split("]", 1)[1].strip() if "]" in text else text
        elif text[:2] in ("- ", "* ", "+ "):
            text = text[2:].strip()
        rows.append(HitRow(day=hit.day.isoformat(), text=text, context=" › ".join(hit.context),
                           status=hit.status if is_todo else None, urgency=hit.urgency,
                           target=Target(hit.relpath, hit.line_no, hit.text)))
    return rows


@dataclass(frozen=True)
class NoteRef:
    """Alles, was eine Oberfläche zum Bearbeiten oder Löschen einer Notiz braucht.

    Attributes:
        relpath: Tagesdatei.
        planned_raw: Dateiinhalt beim Öffnen (Planungsstand; Basis einer
            eventuellen Konfliktdatei in ``NotesService.replace_note_text``).
        original: Inhaltszeilen der Notiz beim Öffnen (Adresse statt ID).
        text: Notiztext für den Editor (Zeilen mit ``\n`` verbunden).
        first_line: Zeilenindex der ersten Inhaltszeile in ``planned_raw``
            (W11: zum Wiederfinden nach eigenen Todo-Änderungen,
            ``pending_todos.rebase_note_ref``).
    """

    relpath: str
    planned_raw: bytes
    original: tuple[str, ...]
    text: str
    first_line: int


def note_ref(relpath: str, doc: Document, note: ParsedNote) -> NoteRef | None:
    """Adresse und Editortext einer Notiz zum Planungszeitpunkt.

    Args:
        relpath: Tagesdatei.
        doc: Dokument, aus dem die Notiz stammt.
        note: Die Notiz.

    Returns:
        ``NoteRef`` oder ``None`` bei leerer Notiz (nichts zu bearbeiten).
    """
    content = note.note.content
    if content is None:
        return None
    original = tuple(line.text for line in doc.source.lines[content.start:content.end])
    return NoteRef(relpath, doc.source.raw, original, "\n".join(original), content.start)


@dataclass(frozen=True)
class TagCheck:
    """Ergebnis der Prüfung einer Tag-Eingabe im Tag-Dialog.

    Attributes:
        name: Gültiger Tag-Name ohne ``#`` oder ``None``.
        message: Begründung (ungültig, Projektkonflikt) bzw. Warnung (Tag existiert schon) oder leer.
        ok: ``True``, wenn mit diesem Tag verschoben werden darf.
    """

    name: str | None
    message: str
    ok: bool


def tag_check(raw: str, project: bool, prefix: str, context: MoveContext,
              count: Callable[[Filter], int]) -> TagCheck:
    """Prüft eine Tag-Eingabe vor dem Verschieben (UI-neutral, für Desktop und Mobile).

    Vorhandene Tags werden nur gemeldet (Warnung, keine Sperre); ungültige
    Namen und Projektkonflikte sperren „Mit Tag verschieben“.

    Args:
        raw: Eingabe.
        project: Schalter „als Projekt“.
        prefix: Projekt-Präfix.
        context: ``NotesService.move_info`` des Todos.
        count: Anzahl Treffer für einen Filter (``len(NotesService.search(…))``).

    Returns:
        Das Prüfergebnis; leere Eingabe ergibt ``ok == False`` ohne Meldung.
    """
    if not raw.strip():
        return TagCheck(None, "", False)
    try:
        name = tag_from_input(raw, project, prefix)
    except ValueError as exc:
        return TagCheck(None, str(exc), False)
    project_name = name.split("/", 1)[1] if project else None
    if project_name is not None and (conflict := context.project_conflict(project_name)):
        return TagCheck(None, conflict, False)
    hits = count(Filter(projekt=project_name) if project_name is not None else Filter(tags=(name,)))
    return TagCheck(name, f"#{name} gibt es schon ({hits} Einträge)." if hits else "", True)


def next_urgency(level: Urgency) -> Urgency:
    """Nächste Stufe beim Tipp auf den Stern: farblos → Gelb → Rot → farblos.

    Der Zyklus gehört zur Oberfläche: Sie berechnet aus der **angezeigten**
    Stufe den Zielzustand und schreibt ihn gebündelt mit ``NotesService.set_todos`` (W11).

    Args:
        level: Angezeigte Stufe.

    Returns:
        Die Zielstufe.
    """
    return Urgency((int(level) + 1) % 3)


def day_label(day: date, today: date) -> str:
    """Beschriftung eines Tages für Tab „Tag“ und Suche.

    Args:
        day: Anzuzeigender Tag.
        today: Heute (aus der Clock des Service).

    Returns:
        ``Heute · Do, 22.10.2026``, ``Gestern · …``, ``Morgen · …`` bzw. ``Di, 20.10.2026``.
    """
    plain = f"{WEEKDAYS[day.weekday()]}, {day:%d.%m.%Y}"
    relative = {0: "Heute", -1: "Gestern", 1: "Morgen"}.get((day - today).days)
    return f"{relative} · {plain}" if relative else plain


def move_choices(today: date) -> list[tuple[str, date]]:
    """Schnellwahl der Zieldaten beim Verschieben eines Todos.

    Args:
        today: Heutiges Datum (aus der Clock des Service).

    Returns:
        ``(Beschriftung, Datum)`` für morgen, übermorgen, den nächsten Montag
        (nach übermorgen; sonst eine Woche später) und in einer Woche, ohne
        doppelte Daten. Die Beschriftung nennt Wochentag und Datum.
    """
    monday = today + timedelta(days=(7 - today.weekday()) % 7 or 7)
    if monday <= today + timedelta(days=2):
        monday += timedelta(days=7)
    raw = [("Morgen", today + timedelta(days=1)), ("Übermorgen", today + timedelta(days=2)),
           ("Nächster Montag", monday), ("In einer Woche", today + timedelta(days=7))]
    seen: set[date] = set()
    choices = []
    for label, day in raw:
        if day not in seen:
            seen.add(day)
            choices.append((f"{label} ({WEEKDAYS[day.weekday()]}, {day:%d.%m.})", day))
    return choices
