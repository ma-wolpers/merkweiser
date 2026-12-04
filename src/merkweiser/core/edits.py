"""Strukturierte Edit-Operationen auf Listenpunkten (reine Planung).

Jede Operation nimmt das **aktuell gelesene** ``Document`` und ein flüchtiges
``Target`` und liefert die neuen Bytes. Weil das Ziel bei jedem Aufruf neu
aufgelöst wird, ist „neu planen auf frischem Stand“ einfach ein erneuter
Aufruf mit dem neu gelesenen Dokument (PLAN.md, Schreibprotokoll Schritt 0).

Minimal-Diff: Es ändert sich jeweils nur die betroffene Zeile bzw. es kommt
genau eine Zeile hinzu. Operationen sind idempotent: Ist der gewünschte
Zustand schon erreicht, kommen die unveränderten Bytes zurück.

Hinweis zur Benennung: ``set_status(status)`` statt „toggle“. Die UI kennt den
gewünschten Zielzustand; ein Umschalten, das neu geplant wird, könnte sonst
nach einer fremden Änderung in die falsche Richtung kippen.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from .document import Document, ParsedNote
from .inline import (MARK, RED_MARK, STATUS_CHAR, ListItem, TodoStatus, Urgency, find_tags, leading_whitespace,
                     parse_list_item, project_name, urgency, urgency_span)
from .outline import Node
from .patch import LineEdit, StaleTargetError, Target, apply_edits, resolve_line

_PROJECT_NAME_RE = re.compile(r"^[\w\-]+(?:/[\w\-]+)*$")


class NotATodoError(ValueError):
    """Die Zielzeile ist kein Todo (bzw. kein Listenpunkt)."""


def set_status(doc: Document, target: Target, status: TodoStatus) -> bytes:
    """Setzt den Zustand eines Todos: offen ``[ ]``, erledigt ``[x]`` oder verpasst ``[-]``.

    Zielzustand statt Umschalten (siehe Modul-Docstring). Das Zeichen kommt aus
    der einen Grammatikquelle ``inline.STATUS_CHAR``. Ein vorhandenes ``[X]``
    bleibt bei „erledigt“ stehen (keine Normalisierung). Ersetzt seit W9 das
    boolesche ``set_done``, das einen ``[-]`` nicht wieder öffnen konnte.

    Args:
        doc: Aktuelles Dokument.
        target: Zeile des Todos.
        status: Gewünschter Zustand; nur ``OPEN``, ``DONE`` oder ``MISSED``.

    Returns:
        Neue Bytes (unverändert, wenn der Zustand schon stimmt). Nur das
        Statuszeichen ändert sich.

    Raises:
        ValueError: ``status`` ist kein Todo-Zustand (``NONE``/``OTHER``).
        StaleTargetError: Ziel nicht eindeutig auffindbar.
        NotATodoError: Zeile ist kein Todo.
    """
    return _set_one(doc, target, status, None)


def set_urgency(doc: Document, target: Target, level: Urgency) -> bytes:
    """Setzt die Dringlichkeitsstufe eines Todos (Zielzustand, kein Umschalten).

    Gelb ist ``==Text==``, Rot ``==🔴Text==`` (geschrieben ohne Leerzeichen nach
    🔴). Beim Markieren bleiben Tags am Zeilenende außerhalb der Hervorhebung:
    ``- [ ] Kisten #keller`` → ``- [ ] ==Kisten== #keller``. Der markierte Text
    bleibt bei jedem Stufenwechsel zeichengenau erhalten; beginnt er mit einem
    Leerzeichen, schreibt Rot ein Trennzeichen mehr, damit das Lesen (das genau
    ein Leerzeichen nach 🔴 schluckt) nichts verliert.

    GRENZE(Ampel): Beginnt der Text selbst mit 🔴, liest Merkweiser Gelb als Rot
    (``==🔴 Feuer==``); die Grammatik kann das nicht unterscheiden.

    Args:
        doc: Aktuelles Dokument.
        target: Zeile des Todos.
        level: Gewünschte Stufe.

    Returns:
        Neue Bytes (unverändert, wenn die Stufe schon stimmt). Nur die Zeile des
        Todos ändert sich; Zeilenenden bleiben.

    Raises:
        StaleTargetError: Ziel nicht eindeutig auffindbar.
        NotATodoError: kein Todo.
        ValueError: Der Inhalt ist leer bzw. enthält selbst ``==`` (die
            Markierung würde dort enden und später Text zerschneiden).
    """
    return _set_one(doc, target, None, level)


@dataclass(frozen=True)
class TodoChange:
    """Gewünschter Zielzustand eines Todos (``None`` = dieses Merkmal nicht ändern).

    Attributes:
        target: Zeile des Todos (Adresse vom Zeichenzeitpunkt).
        status: ``OPEN``, ``DONE``, ``MISSED`` oder ``None``.
        urgency: Ampel-Stufe oder ``None``.
    """

    target: Target
    status: TodoStatus | None = None
    urgency: Urgency | None = None


@dataclass(frozen=True)
class TodoEdit:
    """Ergebnis von ``set_todos``.

    Attributes:
        data: Neue Bytes (unverändert, wenn nichts zu tun war).
        skipped: Nicht übernommene Änderungen mit Grund (Ziel veraltet, kein
            Todo, Ampel nicht möglich).
    """

    data: bytes
    skipped: tuple[tuple[TodoChange, str], ...] = ()


def set_todos(doc: Document, changes: Sequence[TodoChange]) -> TodoEdit:
    """Setzt Zielzustände mehrerer Todos einer Datei in **einem** Edit (W11).

    Alle Ziele werden auf demselben Dokument aufgelöst; je Todo entsteht genau
    eine ``LineEdit`` (Status und Ampel zusammen, ``todo_text``). Anders als
    die Einzel-Operationen bricht ein einzelnes unpassendes Ziel nicht alles
    ab: Es landet mit Grund in ``skipped``, der Rest wird geschrieben. Zwei
    Änderungen, die auf dieselbe Zeile fallen, sind ein Widerspruch; die
    spätere wird übersprungen. Wird bei fremder Änderung einfach neu aufgerufen
    (``step_ops.run_step``).

    Args:
        doc: Frisch gelesenes Dokument.
        changes: Zielzustände; die Reihenfolge entscheidet nur bei Kollisionen.

    Returns:
        Neue Bytes und übersprungene Änderungen.
    """
    edits: dict[int, LineEdit] = {}
    skipped: list[tuple[TodoChange, str]] = []
    for change in changes:
        try:
            edit = _todo_line_edit(doc, change.target, change.status, change.urgency)
        except (StaleTargetError, ValueError) as exc:  # NotATodoError ist ein ValueError
            skipped.append((change, str(exc)))
            continue
        if edit is None:
            continue
        if edit.start in edits:
            skipped.append((change, "dieselbe Zeile wurde schon geändert"))
            continue
        edits[edit.start] = edit
    data = apply_edits(doc.source, [edits[k] for k in sorted(edits)]) if edits else doc.source.to_bytes()
    return TodoEdit(data, tuple(skipped))


def todo_text(line: str, item: ListItem, status: TodoStatus | None = None, level: Urgency | None = None) -> str:
    """Wendet Zielzustand und Ampel-Stufe auf eine Todo-Zeile an (reiner Textkern, W11).

    Einzige Stelle, die Statuszeichen (``inline.STATUS_CHAR``) und Ampel
    (``with_urgency``) auf eine Zeile anwendet: ``set_status``,
    ``set_urgency``, ``set_todos`` und die Oberfläche (aktuelle Adresse einer
    geänderten Zeile) nutzen sie. Das Statuszeichen hat immer ein Zeichen,
    ``item.body_start`` bleibt also gültig. Ein ``[X]`` bleibt bei „erledigt“.

    Args:
        line: Zeile, wie sie in der Datei steht.
        item: ``parse_list_item(line)`` (muss ein Todo sein).
        status: Gewünschter Zustand oder ``None``.
        level: Gewünschte Ampel-Stufe oder ``None``.

    Returns:
        Die neue Zeile (unverändert, wenn alles schon stimmt).

    Raises:
        ValueError: ``status`` ist kein Todo-Zustand bzw. die Ampel ist für
            diesen Inhalt nicht möglich (``with_urgency``).
    """
    if status is not None and item.status is not status:
        if not status.is_todo:
            raise ValueError(f"kein Todo-Zustand: {status.value}")
        col = item.status_col
        assert col is not None
        line = line[:col] + STATUS_CHAR[status] + line[col + 1:]
    if level is not None and item.urgency != level:
        line = line[:item.body_start] + with_urgency(line[item.body_start:], level)
    return line


def _todo_line_edit(doc: Document, target: Target, status: TodoStatus | None,
                    level: Urgency | None) -> LineEdit | None:
    """Plant die Änderung einer Todo-Zeile (gemeinsamer Kern aller Todo-Zustands-Edits).

    Args:
        doc: Aktuelles Dokument.
        target: Zeile des Todos.
        status: Gewünschter Zustand oder ``None``.
        level: Gewünschte Ampel-Stufe oder ``None``.

    Returns:
        Die Zeilenänderung oder ``None``, wenn alles schon stimmt.

    Raises:
        StaleTargetError: Ziel nicht eindeutig auffindbar.
        NotATodoError: kein Todo.
        ValueError: ungültiger Zustand bzw. Ampel nicht möglich.
    """
    if status is not None and not status.is_todo:
        raise ValueError(f"kein Todo-Zustand: {status.value}")
    line_no, item = _todo_at(doc, target)
    text = doc.line_text(line_no)
    new_text = todo_text(text, item, status, level)
    return None if new_text == text else LineEdit(line_no, line_no + 1, (new_text,))


def _set_one(doc: Document, target: Target, status: TodoStatus | None, level: Urgency | None) -> bytes:
    """Ein einzelnes Todo setzen; Fehler werden geworfen (``set_status``/``set_urgency``).

    Args:
        doc: Aktuelles Dokument.
        target: Zeile des Todos.
        status: Gewünschter Zustand oder ``None``.
        level: Gewünschte Ampel-Stufe oder ``None``.

    Returns:
        Neue Bytes (unverändert, wenn alles schon stimmt).
    """
    edit = _todo_line_edit(doc, target, status, level)
    return apply_edits(doc.source, [edit]) if edit else doc.source.to_bytes()


def with_urgency(body: str, level: Urgency) -> str:
    """Setzt die Ampel-Stufe eines Todo-Inhalts (Text hinter der Checkbox); reiner Textkern von ``set_urgency``.

    Regeln wie bei ``set_urgency``: Tags am Ende bleiben außerhalb der
    Markierung, der markierte Text bleibt zeichengenau. Auch der Regel-Dialog
    der Routinen nutzt es (W9).

    Args:
        body: Inhalt hinter der Checkbox.
        level: Gewünschte Stufe.

    Returns:
        Der neue Inhalt (unverändert, wenn die Stufe schon stimmt).

    Raises:
        ValueError: leerer Inhalt bzw. Inhalt mit ``==``.
    """
    span = urgency_span(body)
    if (span is None and level is Urgency.NONE) or (span is not None and urgency(body) == level):
        return body
    if span is None:
        start = len(leading_whitespace(body))
        end = _content_end(body, start)
        if end <= start:
            raise ValueError("leerer Inhalt kann nicht dringend markiert werden")
        before, inner, after = body[:start], body[start:end], body[end:]
        if MARK in inner:
            raise ValueError("Text mit „==“ kann nicht dringend markiert werden")
    else:
        before, inner, after = body[:span.start], body[span.inner_start:span.inner_end], body[span.end:]
    if level is Urgency.NONE:
        return before + inner + after
    red = RED_MARK + (" " if inner.startswith(" ") else "") if level is Urgency.ROT else ""
    return before + MARK + red + inner + MARK + after


def set_project(doc: Document, target: Target, name: str | None, prefix: str) -> bytes:
    """Setzt das explizite Projekt eines Todos (ersetzt alle Projekt-Tags der Zeile).

    Geerbte Projekte bleiben unberührt. ``name=None`` entfernt nur die
    expliziten Projekt-Tags der Zeile.

    Args:
        doc: Aktuelles Dokument.
        target: Zeile des Todos.
        name: Projektname (z. B. ``Umzug``) oder ``None``.
        prefix: Projekt-Präfix (z. B. ``projekt``).

    Returns:
        Neue Bytes.

    Raises:
        StaleTargetError: Ziel nicht eindeutig auffindbar.
        NotATodoError: kein Todo.
        ValueError: ungültiger Projektname.
    """
    if name is not None and not _PROJECT_NAME_RE.match(name):
        raise ValueError(f"ungültiger Projektname: {name!r}")
    line_no, _item = _todo_at(doc, target)
    text = doc.line_text(line_no)
    for tag in reversed(find_tags(text)):
        if project_name(tag, prefix) is not None:
            cut = tag.start - 1 if tag.start > 0 and text[tag.start - 1] == " " else tag.start
            text = text[:cut] + text[tag.end:]
    if name is not None:
        body = text.rstrip()
        text = f"{body} #{prefix}/{name}" + text[len(body):]
    if text == doc.line_text(line_no):
        return doc.source.to_bytes()
    return apply_edits(doc.source, [LineEdit(line_no, line_no + 1, (text,))])


def with_tags(line: str, names: list[str]) -> str:
    """Hängt Tags vor abschließendem Leerraum an eine Zeile an (ohne zu prüfen, ob sie schon da sind).

    Args:
        line: Zeile.
        names: Tag-Namen ohne ``#``.

    Returns:
        Zeile mit angehängten Tags.
    """
    if not names:
        return line
    body = line.rstrip()
    return body + "".join(f" #{name}" for name in names) + line[len(body):]


def tagged_line(line: str, tag: str) -> str:
    """Zeile mit ``#tag``, falls dort noch kein **echter** gleicher Tag steht.

    Ein ``#tag`` in Inline-Code oder einem Link zählt nicht (``inline.find_tags``);
    verglichen wird ohne Groß-/Kleinschreibung.

    Args:
        line: Zeile.
        tag: Tag-Name ohne ``#`` (z. B. ``schule`` oder ``projekt/umzug``).

    Returns:
        Die Zeile, ggf. mit angehängtem Tag vor abschließendem Leerraum.
    """
    if any(found.key == tag.casefold() for found in find_tags(line)):
        return line
    return with_tags(line, [tag])


def add_tag(doc: Document, target: Target, tag: str) -> bytes:
    """Hängt einen Tag an eine beliebige Zeile (Thema, Punkt, Todo), sofern er dort noch fehlt.

    Ersetzt nie etwas, auch keine Projekt-Tags (anders als ``set_project``).

    Args:
        doc: Aktuelles Dokument.
        target: Zeile.
        tag: Tag-Name ohne ``#``.

    Returns:
        Neue Bytes (unverändert, wenn der Tag schon da ist).

    Raises:
        StaleTargetError: Ziel nicht eindeutig auffindbar.
    """
    line_no = resolve_line(doc.source, target)
    text = tagged_line(doc.line_text(line_no), tag)
    if text == doc.line_text(line_no):
        return doc.source.to_bytes()
    return apply_edits(doc.source, [LineEdit(line_no, line_no + 1, (text,))])


def insert_topic(doc: Document, note_index: int, line: str) -> bytes:
    """Fügt eine Themenzeile am Anfang einer Notiz **ohne** Thema ein.

    Args:
        doc: Aktuelles Dokument.
        note_index: Index der Notiz in ``doc.notes``.
        line: Neue Themenzeile (z. B. ``#schule``).

    Returns:
        Neue Bytes.

    Raises:
        ValueError: Die Notiz hat schon ein Thema (oder keinen Inhalt).
    """
    note = doc.notes[note_index]
    roots = note.outline.roots
    if note.note.content is None or not roots or not roots[0].implicit:
        raise ValueError("Die Notiz hat schon ein Thema")
    start = note.note.content.start
    return apply_edits(doc.source, [LineEdit(start, start, (line,))])


def add_todo(doc: Document, note_index: int, text: str, parent: Target | None = None) -> bytes:
    """Fügt ein neues offenes Todo in eine Notiz ein.

    Ohne ``parent`` wird ``- [ ] text`` hinter der letzten Inhaltszeile der
    Notiz eingefügt. Mit ``parent`` wird das Todo als letztes Kind hinter dem
    gesamten Teilbaum des Eltern-Punkts eingefügt; die Einrückung folgt einem
    vorhandenen Kind bzw. dem Eltern-Punkt plus Markerbreite.

    Args:
        doc: Aktuelles Dokument.
        note_index: Index der Notiz.
        text: Inhalt des Todos (eine Zeile).
        parent: Optionaler Eltern-Listenpunkt.

    Returns:
        Neue Bytes.

    Raises:
        ValueError: mehrzeiliger oder leerer Text, leere Notiz.
        StaleTargetError: Eltern-Punkt nicht eindeutig auffindbar.
    """
    if not text.strip() or "\n" in text or "\r" in text:
        raise ValueError("Ein Todo braucht genau eine nicht leere Zeile")
    note = doc.notes[note_index]
    if parent is None:
        if note.note.content is None:
            raise ValueError("leere Notiz")
        at, indent = note.note.content.end, ""
    else:
        parent_note, node = doc.item_at(resolve_line(doc.source, parent))
        at, indent = parent_note.outline.subtree_end(node) + 1, _child_indent(doc, parent_note, node)
    return apply_edits(doc.source, [LineEdit(at, at, (f"{indent}- [ ] {text.strip()}",))])


def _todo_at(doc: Document, target: Target) -> tuple[int, ListItem]:
    """Löst ein Ziel auf und prüft, dass dort ein Todo steht.

    Args:
        doc: Aktuelles Dokument.
        target: Zieladresse.

    Returns:
        Zeilenindex und Listenpunkt-Analyse.

    Raises:
        StaleTargetError: Ziel nicht eindeutig.
        NotATodoError: kein Todo (offen, erledigt, verpasst), oder im Codeblock.
    """
    line_no = resolve_line(doc.source, target)
    item = parse_list_item(doc.line_text(line_no))
    if item is None or not item.is_todo or doc.layout.in_code(line_no):
        raise NotATodoError(f"{target.relpath}:{line_no + 1} ist kein Todo")
    return line_no, item


def _content_end(text: str, start: int) -> int:
    """Ende des Inhalts vor abschließenden Tags und Leerraum.

    Args:
        text: Zeile.
        start: Inhaltsbeginn.

    Returns:
        Spalte, bis zu der die Hervorhebung reichen soll.
    """
    end = len(text.rstrip())
    for tag in reversed(find_tags(text)):
        if tag.end == end and tag.start >= start:
            end = len(text[:tag.start].rstrip())
    return max(end, start)


def _child_indent(doc: Document, note: ParsedNote, node: Node) -> str:
    """Einrückung für ein neues Kind eines Listenpunkts.

    Args:
        doc: Dokument.
        note: Notiz.
        node: Eltern-Punkt.

    Returns:
        Führender Leerraum eines vorhandenen Kind-Punkts, sonst der des Eltern-
        Punkts plus Tab (bei Tab-Einrückung) bzw. Markerbreite + 1 Leerzeichen.
    """
    for child in node.children:
        child_node = note.outline.nodes[child]
        if child_node.item is not None:
            return leading_whitespace(doc.line_text(child_node.lines[0]))
    own = leading_whitespace(doc.line_text(node.lines[0]))
    assert node.item is not None
    return own + ("\t" if "\t" in own else " " * (len(node.item.marker) + 1))
