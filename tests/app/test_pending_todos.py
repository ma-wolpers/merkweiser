"""Tests für die Warteschlange gebündelter Todo-Änderungen (W11, ``app/pending_todos.py``)."""

from pathlib import Path

import pytest

from merkweiser.app.notes_service import NotesService
from merkweiser.app.pending_todos import CONFLICT_MESSAGE, FlushReport, PendingTodos, TodoState, written_target
from merkweiser.app.settings import Settings
from merkweiser.core.inline import TodoStatus, Urgency
from merkweiser.core.patch import Target
from tests.fakes import FakeClock

OPEN = TodoState(TodoStatus.OPEN, Urgency.NONE)
DONE = TodoState(TodoStatus.DONE, Urgency.NONE)


def service(tmp_path: Path, files: dict[str, bytes]) -> NotesService:
    """Gestarteter Service auf einem synthetischen Vault."""
    root = tmp_path / "vault"
    root.mkdir()
    for name, data in files.items():
        (root / name).write_bytes(data)
    svc = NotesService(root, tmp_path / "app", Settings(vault=str(root)), FakeClock())
    svc.start()
    return svc


def test_flush_writes_each_file_once_with_the_last_wanted_state(tmp_path: Path) -> None:
    """Drei Klicks in zwei Dateien → zwei Schreibvorgänge; je Todo zählt der letzte Zielzustand."""
    svc = service(tmp_path, {"2026-01-01.md": b"N\n- [ ] a\n- [ ] b\n", "2026-01-02.md": b"N\n- [ ] c\n"})
    pending = PendingTodos()
    a, b, c = (Target("2026-01-01.md", 1, "- [ ] a"), Target("2026-01-01.md", 2, "- [ ] b"),
               Target("2026-01-02.md", 1, "- [ ] c"))
    pending.put(a, OPEN, DONE)
    pending.put(b, OPEN, TodoState(TodoStatus.OPEN, Urgency.GELB))
    pending.put(b, OPEN, TodoState(TodoStatus.OPEN, Urgency.ROT))  # zweiter Stern-Tipp
    pending.put(c, OPEN, TodoState(TodoStatus.MISSED, Urgency.NONE))
    report = pending.flush(svc)
    assert (report.written, report.problems()) == (2, []) and not pending
    assert (svc.root / "2026-01-01.md").read_bytes() == "N\n- [x] a\n- [ ] ==🔴b==\n".encode()
    assert (svc.root / "2026-01-02.md").read_bytes() == b"N\n- [-] c\n"
    assert len(svc.store.all_ids()) == 2


def test_back_to_the_original_state_writes_nothing(tmp_path: Path) -> None:
    """Abhaken und wieder lösen: Eintrag fällt weg, kein Schreibvorgang; der zuerst gemeldete Ursprung bleibt."""
    svc = service(tmp_path, {"2026-01-01.md": b"N\n- [ ] a\n"})
    pending = PendingTodos()
    a = Target("2026-01-01.md", 1, "- [ ] a")
    pending.put(a, OPEN, DONE)
    pending.put(a, DONE, OPEN)  # die Zeile meldet ihren angezeigten Zustand; zählt nicht als Ursprung
    assert not pending
    assert pending.flush(svc).written == 0 and svc.store.all_ids() == []


def test_one_failing_file_does_not_stop_the_others(tmp_path: Path) -> None:
    """Fehlende Datei → Fehlermeldung; die andere Datei wird trotzdem geschrieben. Veraltetes Ziel → übersprungen."""
    svc = service(tmp_path, {"2026-01-01.md": b"N\n- [ ] a\n- [x] b\n"})
    pending = PendingTodos()
    pending.put(Target("2026-01-09.md", 1, "- [ ] weg"), OPEN, DONE)
    pending.put(Target("2026-01-01.md", 1, "- [ ] a"), OPEN, DONE)
    pending.put(Target("2026-01-01.md", 2, "- [ ] b"), OPEN, TodoState(TodoStatus.MISSED, Urgency.NONE))
    report = pending.flush(svc)
    assert report.written == 1 and len(report.errors) == 1 and "2026-01-09.md" in report.errors[0]
    assert len(report.skipped) == 1 and (svc.root / "2026-01-01.md").read_bytes() == b"N\n- [x] a\n- [x] b\n"
    problems = report.problems()
    assert problems[0].startswith("1 Änderung(en) nicht übernommen") and problems[1] == report.errors[0]


def test_problems_lists_the_conflict_first() -> None:
    """Konfliktdatei → dieselbe Meldung wie bei ``MobileApp.act``."""
    assert FlushReport(written=1, conflicted=True).problems() == [CONFLICT_MESSAGE]


def test_written_target_matches_what_set_todos_writes() -> None:
    """Neue Adresse = gleiche Zeile, Text über ``edits.todo_text``; Unmögliches und Nicht-Todos bleiben."""
    target = Target("x.md", 3, "- [ ] Kisten #keller")
    assert written_target(target, TodoState(TodoStatus.DONE, Urgency.GELB)) == Target(
        "x.md", 3, "- [x] ==Kisten== #keller")
    odd = Target("x.md", 1, "- [ ] a == b")
    assert written_target(odd, TodoState(TodoStatus.OPEN, Urgency.ROT)) == odd
    assert written_target(Target("x.md", 0, "Thema"), DONE) == Target("x.md", 0, "Thema")


@pytest.mark.parametrize("seconds", [0, 0.4, 10.5])
def test_flush_seconds_setting_is_validated(seconds: float) -> None:
    """``flush_seconds``: 0,5 bis 10, Standard 2 (kein 0: nach jedem Schreiben wird neu gezeichnet)."""
    assert Settings().flush_seconds == 2.0 and Settings(flush_seconds=0.5).validated() and Settings(flush_seconds=10)
    with pytest.raises(ValueError):
        Settings(flush_seconds=seconds).validated()


def test_rebase_note_ref_accepts_own_ticks_and_unticks_only() -> None:
    """Eigene Haken (auch ein wieder gelöster) → frische Adresse; jede andere Änderung → ``None``."""
    from merkweiser.app.pending_todos import rebase_note_ref
    from merkweiser.app.views import note_ref
    from merkweiser.core.document import parse_document

    before = parse_document(b"Thema\n- [ ] a\n- [x] b\n\nAndere\n- [ ] c\n")
    ref = note_ref("x.md", before, before.notes[0])
    applied = [(Target("x.md", 1, "- [ ] a"), DONE), (Target("x.md", 2, "- [x] b"), OPEN),
               (Target("x.md", 5, "- [ ] c"), DONE)]
    after = parse_document(b"Thema\n- [x] a\n- [ ] b\n\nAndere\n- [x] c\n")
    fresh = rebase_note_ref(ref, applied, after)
    assert fresh is not None and fresh.text == "Thema\n- [x] a\n- [ ] b" and fresh.planned_raw == after.source.raw
    assert fresh.first_line == ref.first_line
    assert rebase_note_ref(ref, applied, parse_document(b"Thema\n- [x] a\n- [ ] b fremd\n")) is None
    assert rebase_note_ref(ref, applied, parse_document(b"Neu\n\nThema\n- [x] a\n- [ ] b\n")) is None
